"""
Card Service with TigerBeetle Integration
Handles card operations with pending authorization holds
"""

from datetime import datetime, timedelta, timezone
from typing import Dict, Optional, Any
from enum import Enum
from decimal import Decimal
from .card_journal import CardJournal
import os
import uuid
import structlog

from ..infrastructure.tigerbeetle_client import tigerbeetle_client, CARD_LEDGER, FEE_LEDGER
from tigerbeetle import Transfer, TransferFlags

logger = structlog.get_logger(__name__)

# Card Transfer Codes
CARD_PURCHASE_CODE = 8001
CARD_AUTHORIZATION_CODE = 8002
CARD_SETTLEMENT_CODE = 8003
CARD_REVERSAL_CODE = 8004
CARD_CHARGEBACK_CODE = 8005
CARD_FEE_CODE = 8006
CARD_REWARDS_CODE = 8007

class CardType(str, Enum):
    DEBIT = "debit"
    CREDIT = "credit"
    PREPAID = "prepaid"

class TransactionType(str, Enum):
    PURCHASE = "purchase"
    WITHDRAWAL = "withdrawal"
    REFUND = "refund"

class CardServiceTigerBeetle:
    """Card Service with TigerBeetle pending transfers for auth holds"""
    
    def __init__(self, journal=None):
        self.tb = tigerbeetle_client
        self.journal = journal or CardJournal()
        self.cards = {}
        self.fees = {
            "foreign_transaction": Decimal("0.03"),  # 3%
            "atm_withdrawal": Decimal("2.50"),
            "overlimit": Decimal("35.00"),
            "late_payment": Decimal("25.00")
        }
    
    async def authorize_transaction(
        self,
        card_id: str,
        card_account_id: int,
        amount: Decimal,
        merchant_name: str,
        merchant_category: str,
        is_foreign: bool = False,
        **kwargs
    ) -> Dict[str, Any]:
        """
        Authorize card transaction with TigerBeetle pending transfer
        
        Creates pending hold that settles after merchant capture
        """
        
        logger.info("Authorizing card transaction",
                   card_id=card_id,
                   merchant=merchant_name,
                   amount=str(amount))
        
        if is_foreign:
            return {"success": False, "error": "Foreign fee settlement is not configured"}
        try:
            clearing = int(os.environ.get("CARD_CLEARING_ACCOUNT_ID", ""))
            amount_cents = self.tb.to_cents(amount)
        except (ValueError, TypeError):
            return {"success": False, "error": "Invalid amount or clearing configuration"}
        if (not 0 < clearing < (1 << 128) - 1 or clearing == card_account_id
                or type(card_account_id) is not int or not 0 < card_account_id < (1 << 128) - 1
                or not 0 < amount_cents < (1 << 128) - 1):
            return {"success": False, "error": "Invalid account or amount"}
        key = kwargs.get("idempotency_key")
        if not isinstance(key, str) or not 8 <= len(key.strip()) <= 128:
            return {"success": False, "error": "Stable authorization key required"}
        auth_id = self.tb.generate_transfer_id("card-reserve", self.journal.scope, key)
        record = dict(card_account_id=card_account_id, clearing=clearing, amount_cents=amount_cents,
                      expires_at=(datetime.now(timezone.utc) + timedelta(days=3)).isoformat())
        if not await self.journal.change(auth_id, None, "reserving", record):
            return {"success": False, "auth_id": auth_id, "error": "Duplicate authorization key"}
        error = self.tb.create_pending_transfer(auth_id, card_account_id, clearing, amount_cents,
            CARD_LEDGER, CARD_AUTHORIZATION_CODE, timeout_seconds=259200)
        if error is not None or not await self.journal.change(auth_id, "reserving", "pending", record):
            return self._review(auth_id)
        return dict(success=True, auth_id=auth_id, status="approved", amount=float(amount),
                    total=float(amount), foreign_fee=0.0, available_credit_reduced=float(amount),
                    authorization_code=f"AUTH{auth_id}", expires_at=record["expires_at"])

    @staticmethod
    def _review(auth_id):
        return dict(success=False, auth_id=auth_id, status="review_required",
                    error="Reconcile the original ledger ID before retrying")

    async def settle_transaction(self, auth_id: int, final_amount: Optional[Decimal] = None):
        auth = await self.journal.read(auth_id)
        if not auth or auth["status"] != "pending":
            return {"success": False, "error": "Pending authorization required"}
        try:
            capture = auth["amount_cents"] if final_amount is None else self.tb.to_cents(final_amount)
        except (ValueError, TypeError):
            return {"success": False, "error": "Invalid amount"}
        if not 0 < capture <= auth["amount_cents"]:
            return {"success": False, "error": "Capture outside authorized amount"}
        post_id = self.tb.generate_transfer_id("card-capture", str(auth_id))
        auth.update(post_id=post_id, captured_cents=capture)
        if not await self.journal.change(auth_id, "pending", "capturing", auth):
            return self._review(auth_id)
        error = self.tb.post_pending_transfer(post_id, auth_id, 0 if final_amount is None else capture)
        if error is not None or not await self.journal.change(auth_id, "capturing", "settled", auth):
            return self._review(auth_id)
        return dict(success=True, auth_id=auth_id, status="settled", post_id=post_id,
                    captured_cents=capture, original_amount=float(self.tb.from_cents(auth["amount_cents"])),
                    final_amount=float(self.tb.from_cents(capture)))

    async def process_chargeback(self, auth_id: int, reason: str, dispute_amount: Optional[Decimal] = None):
        auth = await self.journal.read(auth_id)
        if not auth or auth["status"] != "settled" or not isinstance(reason, str) or not reason.strip():
            return {"success": False, "error": "Settled capture and reason required"}
        try:
            cents = auth["captured_cents"] if dispute_amount is None else self.tb.to_cents(dispute_amount)
        except (TypeError, ValueError):
            return {"success": False, "error": "Invalid reversal amount"}
        if not 0 < cents <= auth["captured_cents"]:
            return {"success": False, "error": "Reversal exceeds capture or is nonpositive"}
        reversal = self.tb.generate_transfer_id("card-reversal", str(auth_id))
        auth.update(chargeback_id=reversal, reversed_cents=cents, reason=reason)
        if not await self.journal.change(auth_id, "settled", "reversing", auth):
            return self._review(auth_id)
        error = self.tb.create_transfer(reversal, auth["clearing"], auth["card_account_id"],
                                        cents, CARD_LEDGER, CARD_CHARGEBACK_CODE)
        if error is not None or not await self.journal.change(auth_id, "reversing", "charged_back", auth):
            return self._review(auth_id)
        return dict(success=True, status="charged_back", auth_id=auth_id, chargeback_id=reversal,
                    amount=float(self.tb.from_cents(cents)), reversed_cents=cents)

    async def recover(self, auth_id: int):
        """Resolve recorded writes by exact transfer lookup without resubmission."""
        auth = await self.journal.read(auth_id)
        if not auth:
            return self._review(auth_id)
        state = auth["status"]
        debit, credit = auth["card_account_id"], auth["clearing"]
        code, pending, flags = CARD_AUTHORIZATION_CODE, 0, TransferFlags.PENDING
        if state == "reserving":
            key, cents, target = auth_id, auth["amount_cents"], "pending"
            if datetime.now(timezone.utc) >= datetime.fromisoformat(auth["expires_at"]):
                return self._review(auth_id)
        elif state == "capturing":
            key, cents, target = auth["post_id"], auth["captured_cents"], "settled"
            pending, flags = auth_id, TransferFlags.POST_PENDING_TRANSFER
        elif state == "reversing":
            key, cents, target = auth["chargeback_id"], auth["reversed_cents"], "charged_back"
            debit, credit, code, flags = credit, debit, CARD_CHARGEBACK_CODE, TransferFlags.NONE
        else:
            return dict(success=True, status=state)
        t = self.tb.lookup_transfer(key)
        if not t or (t.id, t.amount, t.debit_account_id, t.credit_account_id, t.code,
                     t.ledger, t.pending_id, t.flags) != (key, cents, debit, credit, code,
                     CARD_LEDGER, pending, flags):
            return self._review(auth_id)
        if not await self.journal.change(auth_id, state, target, auth):
            return self._review(auth_id)
        return dict(success=True, status=target)

    async def process_rewards(
        self,
        card_account_id: int,
        transaction_amount: Decimal,
        rewards_rate: Decimal = Decimal("0.02")  # 2% cashback
    ) -> Dict[str, Any]:
        """
        Process card rewards with TigerBeetle transfer
        """
        
        rewards_amount = (transaction_amount * rewards_rate).quantize(Decimal("0.01"))
        
        if rewards_amount <= 0:
            return {"success": True, "rewards_amount": 0.0}
        
        rewards_id = int(uuid.uuid4().int & (1<<63)-1)
        rewards_cents = self.tb.to_cents(rewards_amount)
        
        try:
            transfer = Transfer(
                id=rewards_id,
                debit_account_id=2,  # Rewards expense account
                credit_account_id=card_account_id,
                amount=rewards_cents,
                ledger=CARD_LEDGER,
                code=CARD_REWARDS_CODE,
                flags=TransferFlags.NONE,
                user_data=0,
                timeout=0,
                timestamp=0
            )
            
            results = self.tb.client.create_transfers([transfer])
            
            if results:
                logger.warning("Rewards processing failed", error=str(results[0]))
                return {"success": False, "error": str(results[0])}
            
            logger.info("Rewards processed", rewards_id=rewards_id, amount=rewards_cents)
            
        except Exception as e:
            logger.error("Rewards exception", error=str(e))
            return {"success": False, "error": str(e)}
        
        return {
            "success": True,
            "rewards_id": rewards_id,
            "rewards_amount": float(rewards_amount),
            "rewards_rate": float(rewards_rate * 100),
            "transaction_amount": float(transaction_amount),
            "message": f"Earned ${rewards_amount} cashback"
        }
