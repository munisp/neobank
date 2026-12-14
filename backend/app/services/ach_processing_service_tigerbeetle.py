"""
ACH Processing Service with TigerBeetle Integration
Handles ACH transfers with atomic batch processing
"""

from datetime import datetime, timedelta
from typing import Dict, List, Optional, Any
from enum import Enum
from decimal import Decimal
import os
import uuid
from .rail_journal import RailJournal, current, protected, submit
import structlog

from ..infrastructure.tigerbeetle_client import tigerbeetle_client, ACH_LEDGER, FEE_LEDGER
from tigerbeetle import Transfer, TransferFlags

logger = structlog.get_logger(__name__)

# ACH Transfer Codes
ACH_PPD_DEBIT_CODE = 2001
ACH_PPD_CREDIT_CODE = 2002
ACH_CCD_DEBIT_CODE = 2003
ACH_CCD_CREDIT_CODE = 2004
ACH_WEB_DEBIT_CODE = 2005
ACH_WEB_CREDIT_CODE = 2006
ACH_FEE_CODE = 2007
ACH_RETURN_CODE = 2008

class ACHDirection(str, Enum):
    CREDIT = "credit"
    DEBIT = "debit"

class ACHSECCode(str, Enum):
    PPD = "ppd"  # Prearranged Payment and Deposit
    CCD = "ccd"  # Corporate Credit or Debit
    WEB = "web"  # Internet-Initiated Entry

class ACHStatus(str, Enum):
    PENDING = "pending"
    PROCESSING = "processing"
    SETTLED = "settled"
    RETURNED = "returned"
    FAILED = "failed"

class ACHProcessingServiceTigerBeetle:
    """ACH Processing with TigerBeetle batch transfers"""
    
    def __init__(self, *, journal=None):
        self.journal = journal or RailJournal()
        self.tb = tigerbeetle_client
        self.ach_batches = {}
        self.daily_limits = {
            "daily_debit": Decimal("10000.00"),
            "daily_credit": Decimal("50000.00"),
            "monthly_debit": Decimal("100000.00"),
            "monthly_credit": Decimal("500000.00")
        }
        self.fees = {
            "standard": Decimal("0.25"),
            "same_day": Decimal("1.50"),
            "return": Decimal("2.50")
        }
    
    @protected
    async def initiate_ach_transfer(
        self,
        from_account_id: int,
        to_account_id: int,
        amount: Decimal,
        direction: ACHDirection,
        sec_code: ACHSECCode,
        description: str,
        same_day: bool = False,
        **kwargs
    ) -> Dict[str, Any]:
        """
        Initiate single ACH transfer with TigerBeetle
        
        Uses pending transfers for settlement window
        """
        
        logger.info("Initiating ACH transfer",
                   from_account=from_account_id,
                   to_account=to_account_id,
                   amount=str(amount),
                   direction=direction.value)
        
        try:
            fee_account = int(os.environ["ACH_FEE_ACCOUNT_ID"])
            if not 0 < fee_account < (1 << 128) - 1:
                raise ValueError
        except (KeyError, ValueError):
            return {"success": False, "error": "Configure a fee account on this ledger"}
        if amount <= 0:
            return {"success": False, "error": "Invalid amount"}
        
        # Calculate fee
        fee = self.fees["same_day"] if same_day else self.fees["standard"]
        
        # Generate ACH entry ID
        ach_id = current.get()["base"]
        
        # Determine transfer code based on SEC code and direction
        if sec_code == ACHSECCode.PPD:
            code = ACH_PPD_DEBIT_CODE if direction == ACHDirection.DEBIT else ACH_PPD_CREDIT_CODE
        elif sec_code == ACHSECCode.CCD:
            code = ACH_CCD_DEBIT_CODE if direction == ACHDirection.DEBIT else ACH_CCD_CREDIT_CODE
        else:  # WEB
            code = ACH_WEB_DEBIT_CODE if direction == ACHDirection.DEBIT else ACH_WEB_CREDIT_CODE
        
        amount_cents = self.tb.to_cents(amount)
        fee_cents = self.tb.to_cents(fee)
        
        # Settlement window: same-day or next-day
        timeout = 4 * 3600 if same_day else 24 * 3600  # seconds
        
        try:
            # Create pending ACH transfer (expires unless posted)
            # Plus linked fee transfer
            transfers = [
                Transfer(
                    id=ach_id,
                    debit_account_id=from_account_id if direction == ACHDirection.DEBIT else to_account_id,
                    credit_account_id=to_account_id if direction == ACHDirection.DEBIT else from_account_id,
                    amount=amount_cents,
                    ledger=ACH_LEDGER,
                    code=code,
                    flags=TransferFlags.PENDING | TransferFlags.LINKED,
                    user_data_64=0,
                    timeout=timeout,
                    timestamp=0
                ),
                Transfer(
                    id=ach_id + 1,
                    debit_account_id=from_account_id,
                    credit_account_id=fee_account,  # Fee revenue account
                    amount=fee_cents,
                    ledger=ACH_LEDGER,
                    code=ACH_FEE_CODE,
                    flags=TransferFlags.NONE,
                    user_data_64=0,
                    timeout=0,
                    timestamp=0
                )
            ]
            
            if not transfers or any(type(n) is not int or not 0 < n < (1 << 128) - 1
                                    for t in transfers for n in (t.debit_account_id, t.credit_account_id, t.amount)):
                return {"success": False, "error": "Invalid transfer"}
            if any(fee_account in (t.debit_account_id, t.credit_account_id) or t.debit_account_id == t.credit_account_id
                   for t in transfers[::2]):
                return {"success": False, "error": "Account conflict"}
            results = await submit(self.tb, transfers)
            
            if results:
                error_msg = f"ACH transfer failed: {results[0]}"
                logger.error("ACH transfer failed", error=error_msg)
                return {"success": False, "error": error_msg}
            
            logger.info("ACH transfer created (pending settlement)",
                       ach_id=ach_id,
                       settlement_window=f"{timeout/3600}h")
            
        except Exception as e:
            logger.error("ACH transfer exception", error=str(e))
            return {"success": False, "error": str(e)}
        
        return {
            "success": True,
            "ach_id": ach_id,
            "status": "pending_settlement",
            "amount": float(amount),
            "fee": float(fee),
            "settlement_date": (datetime.now() + timedelta(seconds=timeout)).isoformat(),
            "tigerbeetle_transfer_ids": [ach_id, ach_id + 1],
            "message": f"ACH transfer pending ({'same-day' if same_day else 'next-day'} settlement)"
        }
    
    @protected
    async def process_ach_batch(
        self,
        batch_entries: List[Dict[str, Any]],
        batch_header: Dict[str, Any]
    ) -> Dict[str, Any]:
        """
        Process ACH batch with atomic TigerBeetle batch transfers
        
        All entries in batch succeed or all fail
        """
        
        batch_id = current.get()["base"]
        
        logger.info("Processing ACH batch",
                   batch_id=batch_id,
                   entry_count=len(batch_entries))
        
        try:
            fee_account = int(os.environ["ACH_FEE_ACCOUNT_ID"])
            if not 0 < fee_account < (1 << 128) - 1:
                raise ValueError
        except (KeyError, ValueError):
            return {"success": False, "error": "Configure a fee account on this ledger"}
        transfers = []
        
        for idx, entry in enumerate(batch_entries):
            entry_id = batch_id + idx * 2  # Leave space for fee transfer
            
            amount_cents = self.tb.to_cents(Decimal(str(entry["amount"])))
            fee_cents = self.tb.to_cents(self.fees["standard"])
            
            # Determine code
            direction = ACHDirection(entry["direction"])
            sec_code = ACHSECCode(entry["sec_code"])
            
            if sec_code == ACHSECCode.PPD:
                code = ACH_PPD_DEBIT_CODE if direction == ACHDirection.DEBIT else ACH_PPD_CREDIT_CODE
            elif sec_code == ACHSECCode.CCD:
                code = ACH_CCD_DEBIT_CODE if direction == ACHDirection.DEBIT else ACH_CCD_CREDIT_CODE
            else:
                code = ACH_WEB_DEBIT_CODE if direction == ACHDirection.DEBIT else ACH_WEB_CREDIT_CODE
            
            # Link all transfers in batch
            flags = TransferFlags.PENDING | TransferFlags.LINKED
            
            transfers.append(
                Transfer(
                    id=entry_id,
                    debit_account_id=entry["from_account_id"] if direction == ACHDirection.DEBIT else entry["to_account_id"],
                    credit_account_id=entry["to_account_id"] if direction == ACHDirection.DEBIT else entry["from_account_id"],
                    amount=amount_cents,
                    ledger=ACH_LEDGER,
                    code=code,
                    flags=flags,
                    user_data_64=0,
                    timeout=24 * 3600,  # Next-day settlement
                    timestamp=0
                )
            )
            
            # Fee transfer
            transfers.append(
                Transfer(
                    id=entry_id + 1,
                    debit_account_id=entry["from_account_id"],
                    credit_account_id=fee_account,
                    amount=fee_cents,
                    ledger=ACH_LEDGER,
                    code=ACH_FEE_CODE,
                    flags=TransferFlags.LINKED if idx < len(batch_entries) - 1 else TransferFlags.NONE,
                    user_data_64=0,
                    timeout=0,
                    timestamp=0
                )
            )
        
        try:
            if not transfers or any(type(n) is not int or not 0 < n < (1 << 128) - 1
                                    for t in transfers for n in (t.debit_account_id, t.credit_account_id, t.amount)):
                return {"success": False, "error": "Invalid transfer"}
            if any(fee_account in (t.debit_account_id, t.credit_account_id) or t.debit_account_id == t.credit_account_id
                   for t in transfers[::2]):
                return {"success": False, "error": "Account conflict"}
            results = await submit(self.tb, transfers)
            
            if results:
                error_msg = f"Batch failed: {len(results)} errors"
                logger.error("ACH batch failed", error=error_msg, errors=[str(r) for r in results])
                return {
                    "success": False,
                    "error": error_msg,
                    "failed_count": len(results)
                }
            
            logger.info("ACH batch processed successfully",
                       batch_id=batch_id,
                       entry_count=len(batch_entries))
            
        except Exception as e:
            logger.error("ACH batch exception", error=str(e))
            return {"success": False, "error": str(e)}
        
        self.ach_batches[batch_id] = {
            "batch_id": batch_id,
            "entry_count": len(batch_entries),
            "total_debits": sum(Decimal(str(e["amount"])) for e in batch_entries if e["direction"] == "debit"),
            "total_credits": sum(Decimal(str(e["amount"])) for e in batch_entries if e["direction"] == "credit"),
            "status": ACHStatus.PROCESSING.value,
            "created_at": datetime.now().isoformat(),
            "settlement_date": (datetime.now() + timedelta(days=1)).isoformat()
        }
        
        return {
            "success": True,
            "batch_id": batch_id,
            "entry_count": len(batch_entries),
            "status": "processing",
            "settlement_date": self.ach_batches[batch_id]["settlement_date"],
            "message": "ACH batch submitted for processing"
        }
    
    async def return_ach_transfer(
        self,
        ach_id: int,
        return_code: str,
        reason: str
    ) -> Dict[str, Any]:
        """
        Return/reverse ACH transfer with TigerBeetle reversal
        """
        
        logger.info("Returning ACH transfer", ach_id=ach_id, return_code=return_code)
        
        original = self.tb.lookup_transfer(ach_id)
        if (not original or original.ledger != ACH_LEDGER or not original.flags & TransferFlags.PENDING
                or original.code not in {ACH_PPD_DEBIT_CODE, ACH_PPD_CREDIT_CODE, ACH_CCD_DEBIT_CODE,
                                         ACH_CCD_CREDIT_CODE, ACH_WEB_DEBIT_CODE, ACH_WEB_CREDIT_CODE}):
            return {"success": False, "error": "Verified pending ACH entry required"}
        return_id = self.tb.generate_transfer_id("ach-void", str(ach_id))
        if self.tb.void_pending_transfer(return_id, ach_id) is not None:
            return {"success": False, "status": "review_required", "return_id": return_id}
        return dict(success=True, status="hold_voided", original_ach_id=ach_id, return_id=return_id,
                    return_code=return_code, reason=reason, return_fee=0)
