"""
Account management service with TigerBeetle integration
"""
import secrets
import string
from decimal import Decimal
from typing import List, Optional, Dict, Any
from datetime import datetime, timezone
import structlog

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, update, and_
from sqlalchemy.orm import selectinload
import httpx

from config.settings import settings
from database.models import User, Account, AccountType, AccountStatus
from app.schemas.accounts import AccountCreate, AccountResponse, AccountUpdate
from app.exceptions.accounts import (
    AccountNotFoundError,
    InsufficientBalanceError,
    AccountInactiveError,
    DailyLimitExceededError,
    MonthlyLimitExceededError,
    TigerBeetleUnavailableError
)

logger = structlog.get_logger()


class TigerBeetleClient:
    """CONSOLIDATED adapter — delegates to the canonical singleton client in
    app.infrastructure.tigerbeetle_client (binary protocol, two-phase
    transfers, constraints, reconciliation lookups). The previous
    implementation spoke ad-hoc HTTP to TIGERBEETLE_URL and diverged in
    semantics; this shim preserves the async dict-based call sites below
    while ensuring one client generation platform-wide."""

    def __init__(self):
        from app.infrastructure.tigerbeetle_client import tigerbeetle_client
        self._tb = tigerbeetle_client

    async def create_account(self, account_data: Dict[str, Any]) -> Dict[str, Any]:
        """Create account in TigerBeetle (binary protocol)."""
        import uuid as _uuid
        from app.infrastructure.tigerbeetle_client import uuid_to_u128, string_to_u128
        raw_id = account_data.get("id", "")
        try:
            account_id = uuid_to_u128(_uuid.UUID(str(raw_id)))
        except (ValueError, AttributeError):
            account_id = string_to_u128(str(raw_id))
        code = account_data.get("code", 1)
        code_val = getattr(code, "value", code)
        try:
            code_val = int(code_val) if str(code_val).isdigit() else hash(str(code_val)) % 1000 + 1
        except (TypeError, ValueError):
            code_val = 1
        ok = self._tb.create_account(
            account_id=account_id,
            ledger=int(account_data.get("ledger", 1)),
            code=code_val,
        )
        if not ok and not self._tb.is_available():
            raise TigerBeetleUnavailableError("TigerBeetle ledger is unavailable.")
        return {"id": str(account_id)}

    async def get_account_balance(self, account_id: str) -> Dict[str, Any]:
        """Get balance from TigerBeetle (source of truth)."""
        from decimal import Decimal as _D
        try:
            aid = int(str(account_id))
        except ValueError:
            from app.infrastructure.tigerbeetle_client import string_to_u128
            aid = string_to_u128(str(account_id))
        details = self._tb.get_account_details(aid)
        if details is None:
            if settings.ENVIRONMENT == "production":
                raise TigerBeetleUnavailableError(
                    "TigerBeetle ledger is unavailable. Cannot retrieve account balance.")
            raise TigerBeetleUnavailableError(
                "TigerBeetle unavailable - balance will be fetched from database")
        return details  # {"balance": Decimal, "available_balance": Decimal, ...}

    async def update_account_balance(self, account_id: str, amount: Decimal,
                                     transaction_id: str) -> Dict[str, Any]:
        """Post a balance-affecting transfer against the clearing account."""
        from app.infrastructure.tigerbeetle_client import string_to_u128, AccountCode
        try:
            aid = int(str(account_id))
        except ValueError:
            aid = string_to_u128(str(account_id))
        clearing = string_to_u128("system:clearing")
        cents = self._tb.to_cents(abs(amount))
        debit, credit = (clearing, aid) if amount >= 0 else (aid, clearing)
        err = self._tb.create_transfer(
            transfer_id=self._tb.generate_transfer_id(transaction_id),
            debit_account_id=debit, credit_account_id=credit,
            amount=cents, ledger=1, code=AccountCode.CUSTOMER,
        )
        if err:
            raise TigerBeetleUnavailableError(f"TigerBeetle transfer failed: {err}")
        return {"posted": True, "transaction_id": transaction_id}


class AccountService:
    """Account management service with comprehensive features"""
    
    def __init__(self):
        self.tigerbeetle = TigerBeetleClient()
    
    def generate_account_number(self) -> str:
        """Generate unique account number"""
        # Nigerian bank account format: 10 digits
        # First 3 digits: bank code (e.g., 999 for NeoBank)
        # Last 7 digits: unique account identifier
        bank_code = "999"
        unique_part = ''.join(secrets.choice(string.digits) for _ in range(7))
        return bank_code + unique_part
    
    async def create_account(self, db: AsyncSession, user_id: str, account_data: AccountCreate) -> AccountResponse:
        """Create a new bank account"""
        
        # Verify user exists
        user_result = await db.execute(select(User).where(User.id == user_id))
        user = user_result.scalar_one_or_none()
        if not user:
            raise AccountNotFoundError("User not found")
        
        # Generate unique account number
        account_number = self.generate_account_number()
        
        # Ensure account number is unique
        while await self._account_number_exists(db, account_number):
            account_number = self.generate_account_number()
        
        # Create account in database
        db_account = Account(
            account_number=account_number,
            user_id=user_id,
            account_type=account_data.account_type,
            account_name=account_data.account_name,
            currency=account_data.currency or "NGN",
            daily_limit=account_data.daily_limit or Decimal("1000000"),  # ₦1M default
            monthly_limit=account_data.monthly_limit or Decimal("10000000"),  # ₦10M default
        )
        
        db.add(db_account)
        await db.flush()  # Get the ID without committing
        
        # Create account in TigerBeetle
        try:
            tigerbeetle_data = {
                "id": str(db_account.id),
                "code": account_data.account_type.value,
                "ledger": 1,  # Default ledger
                "flags": 0,
                "user_data": str(user_id)
            }
            
            tigerbeetle_response = await self.tigerbeetle.create_account(tigerbeetle_data)
            db_account.tigerbeetle_account_id = tigerbeetle_response.get("id")
            
        except Exception as e:
            logger.warning("TigerBeetle account creation failed, continuing without", error=str(e))
        
        await db.commit()
        await db.refresh(db_account)
        
        logger.info(
            "Account created successfully",
            account_id=str(db_account.id),
            account_number=account_number,
            user_id=user_id
        )
        
        return AccountResponse.from_orm(db_account)
    
    async def get_user_accounts(self, db: AsyncSession, user_id: str) -> List[AccountResponse]:
        """Get all accounts for a user"""
        
        result = await db.execute(
            select(Account)
            .where(Account.user_id == user_id)
            .order_by(Account.created_at.desc())
        )
        accounts = result.scalars().all()
        
        # Update balances from TigerBeetle
        account_responses = []
        for account in accounts:
            try:
                if account.tigerbeetle_account_id:
                    balance_data = await self.tigerbeetle.get_account_balance(account.tigerbeetle_account_id)
                    account.balance = Decimal(str(balance_data.get("balance", 0)))
                    account.available_balance = Decimal(str(balance_data.get("available_balance", 0)))
            except Exception as e:
                logger.warning("Failed to get balance from TigerBeetle", account_id=str(account.id), error=str(e))
            
            account_responses.append(AccountResponse.from_orm(account))
        
        return account_responses
    
    async def get_account(self, db: AsyncSession, account_id: str, user_id: Optional[str] = None) -> AccountResponse:
        """Get account by ID"""
        
        query = select(Account).where(Account.id == account_id)
        if user_id:
            query = query.where(Account.user_id == user_id)
        
        result = await db.execute(query)
        account = result.scalar_one_or_none()
        
        if not account:
            raise AccountNotFoundError("Account not found")
        
        # Update balance from TigerBeetle
        try:
            if account.tigerbeetle_account_id:
                balance_data = await self.tigerbeetle.get_account_balance(account.tigerbeetle_account_id)
                account.balance = Decimal(str(balance_data.get("balance", 0)))
                account.available_balance = Decimal(str(balance_data.get("available_balance", 0)))
        except Exception as e:
            logger.warning("Failed to get balance from TigerBeetle", account_id=account_id, error=str(e))
        
        return AccountResponse.from_orm(account)
    
    async def get_account_by_number(self, db: AsyncSession, account_number: str) -> Optional[AccountResponse]:
        """Get account by account number"""
        
        result = await db.execute(
            select(Account).where(Account.account_number == account_number)
        )
        account = result.scalar_one_or_none()
        
        if not account:
            return None
        
        # Update balance from TigerBeetle
        try:
            if account.tigerbeetle_account_id:
                balance_data = await self.tigerbeetle.get_account_balance(account.tigerbeetle_account_id)
                account.balance = Decimal(str(balance_data.get("balance", 0)))
                account.available_balance = Decimal(str(balance_data.get("available_balance", 0)))
        except Exception as e:
            logger.warning("Failed to get balance from TigerBeetle", account_number=account_number, error=str(e))
        
        return AccountResponse.from_orm(account)
    
    async def update_account(self, db: AsyncSession, account_id: str, user_id: str, update_data: AccountUpdate) -> AccountResponse:
        """Update account information"""
        
        # Get existing account
        result = await db.execute(
            select(Account).where(
                and_(Account.id == account_id, Account.user_id == user_id)
            )
        )
        account = result.scalar_one_or_none()
        
        if not account:
            raise AccountNotFoundError("Account not found")
        
        # Update fields
        update_dict = update_data.dict(exclude_unset=True)
        
        for field, value in update_dict.items():
            setattr(account, field, value)
        
        account.updated_at = datetime.now(timezone.utc)
        
        await db.commit()
        await db.refresh(account)
        
        logger.info("Account updated successfully", account_id=account_id, user_id=user_id)
        
        return AccountResponse.from_orm(account)
    
    async def close_account(self, db: AsyncSession, account_id: str, user_id: str) -> AccountResponse:
        """Close an account"""
        
        # Get account
        account = await self.get_account(db, account_id, user_id)
        
        # Check if account has balance
        if account.balance > 0:
            raise InsufficientBalanceError("Cannot close account with positive balance")
        
        # Update account status
        await db.execute(
            update(Account)
            .where(and_(Account.id == account_id, Account.user_id == user_id))
            .values(
                status=AccountStatus.CLOSED,
                updated_at=datetime.now(timezone.utc)
            )
        )
        
        await db.commit()
        
        logger.info("Account closed successfully", account_id=account_id, user_id=user_id)
        
        # Return updated account
        return await self.get_account(db, account_id, user_id)
    
    async def check_account_limits(self, db: AsyncSession, account_id: str, amount: Decimal) -> bool:
        """Check if transaction amount is within account limits"""
        
        # This would typically check daily/monthly spending limits
        # For now, return True (implement based on business rules)
        return True
    
    async def _account_number_exists(self, db: AsyncSession, account_number: str) -> bool:
        """Check if account number already exists"""
        result = await db.execute(
            select(Account).where(Account.account_number == account_number)
        )
        return result.scalar_one_or_none() is not None


# Global account service instance
account_service = AccountService()
